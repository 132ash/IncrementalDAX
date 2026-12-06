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
| [动机实验总览](../../moti/README.md) | 固定工作负载、基线系统与复现入口。 |
| [单应用实验](../../moti/experiments/exp1-single-app-smoke/README.md) | Prettier 单任务在 AgentENV 与 TrEnv-X 上的执行。 |
| [多轮实验](../../moti/experiments/exp2-multi-rounds/README.md) | 连续工具轮、状态保存与文件访问。 |
| [RL 分叉实验](../../moti/experiments/exp3-RL-fork/README.md) | Prettier、Sphinx、Xarray 的主干与分支轨迹。 |
| [基线 AgentENV](../../moti/experiments/exp3-RL-fork/systems/agentenv/README.md) | AgentENV 分支实验与持久化配置。 |
| [基线 TrEnv-X](../../moti/experiments/exp3-RL-fork/systems/trenvx/README.md) | TrEnv-X 分支实验与运行入口。 |
| [结果目录](../../moti/results/README.md) | 动机实验的结果组织与证据位置。 |
| [IDAX 性能评估](../idaxfs/PERFORMANCE.md) | 当前实现、完整场景矩阵与机制结果。 |

## 关联实验代码与结果

与本目录对应的固定工作负载脚本、实验输入与汇总结果分别位于仓库顶层的 `moti/experiments/` 与 `moti/results/`；IDAX 主系统的性能脚本与最终实验数据位于 `idaxfs/performance/`。
