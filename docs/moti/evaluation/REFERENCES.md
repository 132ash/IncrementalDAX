# 参考论文、适用方法与证据索引

核对日期：2026-11-30。以下区分“已读取的论文/代码说明”“已有项目测量”和“本计划提出的实验”，不将论文数字当作本机复现结果。本文不声称穷尽截至 FAST'28 投稿时的相关工作；正式实验冻结及投稿前再核对版本。

## 1. 四篇指定参考工作的用法

### DeltaBox：端到端与状态语义

采用 [arXiv v3，2026-11-13](https://arxiv.org/html/2605.22781v3)，正式题名为 *DeltaBox: Millisecond-Scale Sandbox Checkpoint and Rollback for Stateful AI Agents*。§6.1–6.3 的顺序是设置、MCTS / rollout fanout、分阶段 C/R、写放大和正确性。设置包含 96 物理核服务器、NVMe、4 vCPU / 8 GB microVM；12 条 SWE-Search 轨迹，每条 30 iterations。baseline 同时覆盖文件与进程恢复，并区分进程与 VM 粒度。

对本项目的启发是先固定同一事件/任务，再解释生命周期成本；同时区分热模板、异步完成和耐久恢复。论文的毫秒级 request-return 不能直接与 IDAX 的完整持久保存加多 VM 恢复相除。需要读取 v3 的 baseline 定义，不能沿用旧版本中 CRIU+cp 的描述。

[官方 AE](https://github.com/delta-box/delta-box-ae)已提供 runtime、kernel、驱动和数据入口；其 README 标记 published v3 可用、v4 boot layer 尚未发布。本次核对了入口和说明，未下载大镜像或运行实验。项目网页仍含旧题名与旧数字，引用以固定论文版本及对应 artifact 为准。

### TVCache：控制器与环境后端分离

采用 [v1，2026-02-11](https://arxiv.org/html/2602.10986v1)。§4 先评估 Terminal-Bench、SkyRL-SQL 和 EgoSchema，再检查训练奖励、缓存微基准及 proactive fork 内存；设置包含不同规模的 sandbox 服务器，Terminal-Bench easy 的服务器为 128 核 / 128 GB。§4.6 还统计活跃与缓存环境的生命周期内存。

本项目应借鉴逻辑请求/实际执行分离、工具时间之外的整体成本、保留状态的内存账，以及相同 controller 接不同后端。Appendix E 的 Terminal-Bench fork 使用 Docker commit 并恢复 env/cwd，不能据此声称任意 live process 被恢复。

[公开实现](https://github.com/TVCache/TVCache)提供 TCG 服务/客户端，示例主要是视频训练。不能假设 shell / microVM adapter 已经可直接使用；本地 motivation 的确定性前缀树遍历也不等于完整线上 TVCache。

### AgileLog：分支规模、干扰与元数据

采用 [v2，2026-04-19](https://arxiv.org/html/2604.14590v2)。§6 逐项检验 fork 延迟、父任务干扰、多分支、消融、元数据内存、递归查询、promote 和真实 agent 应用。实验使用 CloudLab xl170；9 个 MinIO 节点、3 个 metadata replicas，broker 独立节点，4 KB records。没有等价 fork baseline 的功能采用系统变体，适用子集才与 Kafka 比较。

这支持本项目用同栈机制变体回答不可直接替代的功能，同时补独立外部系统。应测“创建分支是否拖慢父/邻居”和“共享正文后是否转为元数据瓶颈”。其 continuous fork 与 IDAX 的不可变切点语义不同，Bolt 不列为 POSIX 文件系统 baseline。

### RASK：强 baseline、全量与子集评估

采用 [FAST'26 正式论文](https://www.usenix.org/system/files/fast26-zhao.pdf)及[会议页](https://www.usenix.org/conference/fast26/presentation/zhao)。§7 组织为设置、总体性能、并发、工作负载/参数敏感性、消融和其他场景。主要平台为 Xeon Platinum 8369B / 96 GB；其他场景另用双路 Gold 5317。全量 Alibaba trace 覆盖约 1.8k 虚拟盘，抽取 100 盘做较昂贵子实验；Table 2 比较适配方式后选择强 baseline 变体。

可借鉴“固定完整应用集做总结果，代表子集做消融”的成本分配，以及内存和吞吐并列、基于特征解释敏感性的方法。本项目应发布 baseline 配置选择过程，而非只测默认弱配置。RASK 是内存索引，不是 sandbox FS，不能把其 trace 或吞吐作为我们的应用证据。

## 2. 方法到本项目实验的映射

| 参考方法 | 本计划的落点 | 需要避免的误用 |
| --- | --- | --- |
| DeltaBox：同轨迹状态管理与整体完成时间 | E1/E3，事件图、ready、首工具、持久完成四个边界 | 直接引用论文倍数；只比热进程 fork 与完整 VM 保存 |
| TVCache：缓存、执行与训练分别统计 | E1/E8，固定控制策略和逻辑工作量，再接真实 controller | 将少执行工具的收益算作 DAX 提速；将容器 commit 当进程快照 |
| AgileLog：父任务干扰、分支宽度与元数据深度 | E5/E6，victim 与 fanout、FD/清单/层依赖 | 把本机共享内存视为天然性能隔离；忽略来源/快照管理 |
| RASK：强适配 baseline、全量/子集分工 | E0/E1/E7，四方主矩阵与代表性消融 | 不同指标挑不同配置拼成一条 baseline；把参数扫当应用泛化 |

这些是本计划的迁移建议，不是四篇论文对 IDAX 的实验证明。

## 3. 额外竞争路线与证据边界

| 来源 | 本次核对 / 使用范围 | 对计划的影响 |
| --- | --- | --- |
| [virtiofs 官方设计](https://virtio-fs.gitlab.io/design.html) | 已读取 DAX/shared file design；未构建指定版本 | 必须审计 DAX window、共享 inode、私有 upper 和快照能力，不能只比较普通 virtiofs 后称击败 DAX |
| [TClone v1 §4.3](https://arxiv.org/html/2605.17320v1#S4.SS3) | 已读取文件缓存版本化/CoW 设计；未运行 | 增量来源共享应回应版本化 page-cache 路线；隔离粒度不同，子集比较 |
| [CPC 官方机构记录](https://yonsei.elsevierpure.com/en/publications/cpc-coordinated-page-cache-for-serverless-computing/) | 由[本地文献调查](../literature/2026-10-28-incremental-dax-survey.md)纳入待核实项；本次未取得全文 | 不根据摘要断言新历史页不受支持；后续确定是否可做机制对照 |
| [DADI §6](https://www.usenix.org/system/files/atc20-li-huiba.pdf) 与 [Satori](https://www.usenix.org/legacy/event/usenix09/tech/full_papers/milos/milos_html/index.html) | 本次沿用[已有调查](../literature/2026-10-28-incremental-dax-survey.md)的阅读结论，未重新复现 | 论文新意需落在封层、映射生命周期、一致性与净收益，不只说“共享文件页” |

对未来复现，记录 artifact revision、所需硬件、部署差异及失败点。没有取得代码或没有完成移植，不等于对方机制不可行。

## 4. 外部 trajectory 的审计范围

输入仓库：[AgentSandboxWorkloadResults，固定提交 cbe767b](https://github.com/RyanShen30/AgentSandboxWorkloadResults/tree/cbe767b2aa23ceb59875b1cb0a7a6141c749312a)。本次实际读取了 README、初筛、数据范围、primary run manifest、summary 数值、关键任务 replay 命令、阶段汇总、异步 barrier 及 materializer。读取命令仅用于审计，没有执行其中脚本。

| 核对项 | 结论 |
| --- | --- |
| 主批次 | 2026-10-24 至 25，10 个任务；按 primary 清单选定，不混历史结果 |
| 数值复核 | summary 合计 652 actions、662 file boundaries、452.603942904 s 扫描 |
| 关键切点 | PDF.js 的 npm 安装后、C4 生成 shard 后、CompCert 可用工具链后、Cython 扩展构建后，可作为候选 |
| 对当前 FS 的缺口 | 单 VM 驻留不证明跨 VM PFN 共享；未记录生产 fork 分布；来源页重读与 mount eligibility 待补 |
| 复现缺口 | 有公开命令/数值，但缺完整 payload/输入归档、镜像和部分封闭依赖；不能保证 clone 即运行 |
| 本次未做 | 取得私有归档、重新下载/运行任务、对 IDAX 采样、训练或生成新 agent 分支 |

逐任务数据、原来源与具体路径集中在 [WORKLOADS.md](WORKLOADS.md)，包括原判题、预期失败和观察器限制。

## 5. 本地证据读取顺序

| 资料 | 在计划中的用途 |
| --- | --- |
| [ideas.md](../../incremental-dax/docs/ideas.md) | 机制、实际收益与部署收益三层区分；base-only 对照的必要性 |
| [架构](../../incremental-dax/docs/ARCHITECTURE.md)、[文件访问](../../incremental-dax/docs/FILE-ACCESS.md) | DAX / folio 的责任边界、COW、来源策略和小文件 fallback |
| [清单](../../incremental-dax/docs/SOURCE-CATALOG.md)、[checkpoint](../../incremental-dax/docs/NATIVE-CHECKPOINT.md) | 离线成本、运行时增量、fanout 交接、完整 VM 恢复与跨机限制 |
| [性能结果](../../incremental-dax/performance/RESULTS.md)、[配置](../../incremental-dax/performance/CONFIGURATIONS.md) | 历史数据的版本/样本/拓扑，不能当最终版结果 |
| [现有性能计划](../../incremental-dax/performance/PLAN.md) | 可直接延续的写入、冷读、完整任务、压力和长历史工作 |
| [最新优化记录](../../incremental-dax/improvement/20261129-checkpoint-latency/STEP.md) | P1–P4 具体改动、默认 prepare off；P5 首批 75 个有效样本后仍在追加回归确认 |
| [动机](../moti/moti.md)、[Exp3](../../motivation/experiments/exp3-RL-fork/README.md) | 外生分支策略与条件收益；真实任务不等于生产 RL trace |
| [baseline 说明](../baselines/README.md)与[原任务说明](../workload/README.md) | 本地修改范围、语义差异、输入来源及失败处理 |

本目录是论文 evaluation 的上层方案，现有实现文档和实验记录继续保留其具体版本事实。新正式结果产生后，先更新所属数据批次和性能汇总，再据此修改论文结论；不在计划中预填加速倍数或胜出目标。
