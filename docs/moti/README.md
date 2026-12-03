# 研究动机、基线对比与评估规划（`docs/moti/`）

本目录记录了 **IncrementalDAX（IDAX）** 立项背景下的问题分析、基线系统剖析、工作负载设计以及系统评估规划。如果你想了解“为什么现有的块设备快照或传统 DAX 方案无法很好地满足有状态 Agent 沙箱”，本目录提供了完整的背景材料；如果你想直接阅读 IDAX 自身的架构与实现，请前往 [docs/idaxfs/README.md](../idaxfs/README.md)。

## 核心问题背景

在代码修复、强化学习（RL）采样和树搜索（如 GRPO、BPO、TVCache）等 Agent 场景中，系统往往需要围绕同一个代码仓库或环境并发运行多条 rollout，并在执行过程中频繁保存 checkpoint、从中间状态派生多个子分支（branch）。这类负载同时具有四个特征：

1. **强隔离要求**：每个 rollout 需要独立的内核与虚拟机（VM）边界，防止 Agent 执行不可信命令时相互污染。
2. **高度重复的只读文件访问**：多个同源沙箱会反复读取相同的代码库、依赖包与中间编译产物。
3. **频繁的增量写入与分叉**：沙箱在执行过程中会产生大量局部修改，随后保存为新版本并继续派生子沙箱。
4. **对内存密度与恢复时延敏感**：内存占用直接决定单机并发沙箱数，而分支 restore 时延决定树搜索与探索效率。

现有方案在这一场景下面临明显矛盾：

- **纯块设备按需镜像（如 OverlayBD / AgentENV）**：虽然可以通过宿主机 Direct I/O 消除宿主机与客户机之间的双重缓存，但每个 VM 仍需在各自的 guest page cache 中缓存一份相同的文件内容，导致多沙箱并发时物理内存成倍重复。
- **传统只读 pmem DAX（如 TrEnv-X 的静态只读层）**：虽然能共享宿主物理页，但通常要求预先将镜像转为只读格式，难以在沙箱运行期间把新写入的增量数据平滑地转化为“后续分支也可继续共享”的只读层。

## 目录导航

| 子目录 / 文件 | 说明 |
| :--- | :--- |
| [moti.md](moti.md) | 详细阐述有状态 Agent 沙箱的负载特征与内存/I/O 瓶颈。 |
| [COW和DAX对比.md](COW和DAX对比.md) | 对比宿主机 CoW 内存映像与 DAX 直接映射在共享粒度、缺页成本与写隔离上的差异。 |
| [baselines/](baselines/README.md) | 记录基线系统 `AgentENV`（[agentenv.md](baselines/agentenv.md)）与 `TrEnv-X`（[trenvx.md](baselines/trenvx.md)）的架构与适配修改。 |
| [workload/](workload/README.md) | 介绍固定工作负载（`prettier-14400`、`prettier-6604`、`sphinx-7590`、`xarray-6992`）的来源与读写特征。 |
| [evaluation/](evaluation/README.md) | 系统评估方案，包括基线选择（`BASELINES.md`）、实验矩阵（`EXPERIMENTS.md`）、测量方法（`METHODOLOGY.md`）与工作负载定义（`WORKLOADS.md`）。 |
| [deployment/](deployment/README.md) | 基线系统与在线 Agent（如 Claude Code + DeepSeek）的部署及实验复现记录。 |
| [literature/](literature/README.md) | 相关文献调研笔记（见 `2026-10-28-incremental-dax-survey.md`）。 |
| [agentenv-incremental-dax/](agentenv-incremental-dax/README.md) | 历史入口页，现已统一指向 [docs/idaxfs/](../idaxfs/README.md)。 |

## 关联实验代码与结果

与本目录对应的固定工作负载脚本、实验输入与汇总结果分别位于仓库顶层的 `moti/experiments/` 与 `moti/results/`；IDAX 主系统的性能脚本与最终实验数据位于 `idaxfs/performance/`。
