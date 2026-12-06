# IncrementalDAX 文档总览

本目录收录 **IncrementalDAX（IDAX）** 项目的完整技术文档、研究动机、评估设计与复现说明。IDAX 是一套面向**有状态 Agent 沙箱**的文件系统与存储协同方案，核心目标是在每个 rollout 保持独立虚拟机（VM）强隔离的前提下，让同源派生的多个沙箱在宿主机上共享不可变文件内容的物理内存页（包括基础镜像与增量 checkpoint 新封存的数据），同时将所有写入隔离在各自的私有层中。

## 推荐阅读路径

如果你是**第一次了解项目**，建议按以下顺序阅读：

1. [项目总入口](../README.md)：快速了解仓库布局、软件栈版本与定位。
2. [IDAX 系统总览](idaxfs/README.md)：从系统设计的角度，用平实的语言理解 IDAX 要解决的核心矛盾、整体思路、关键机制与实测效果。
3. [系统架构](idaxfs/ARCHITECTURE.md)：理清 guest 内核、QEMU、KVM、用户态存储服务与控制器的职责边界，以及三级地址映射关系。
4. [性能优化详解](idaxfs/OPTIMIZATIONS.md) 与 [设计取舍（Tradeoffs）](idaxfs/TRADEOFFS.md)：了解每一项工程优化的来龙去脉，以及设计上为了这些收益付出了哪些代价。
5. [性能测试报告](idaxfs/PERFORMANCE.md)：查看当前三组 Canary、18 场景完整矩阵与机制微基准。

如果你计划**编译运行、二次开发或复现实验**，可直接查看：

- [构建与运行环境](idaxfs/BUILD.md)
- [测试与验证体系](idaxfs/TESTING.md)
- [仓库结构与发布规范](idaxfs/REPOSITORY.md)

## 文档目录索引

### 1. IDAX 核心设计与实现（`docs/idaxfs/`）

| 文档 | 内容定位 |
| :--- | :--- |
| [README.md](idaxfs/README.md) | **系统总览**：问题背景、核心思想、整体工作流与核心结论（适合作为论文式导读）。 |
| [ARCHITECTURE.md](idaxfs/ARCHITECTURE.md) | **系统架构**：六层组件职责、三级地址映射、嵌套虚拟化实验环境与源码导航。 |
| [SOURCE-CATALOG.md](idaxfs/SOURCE-CATALOG.md) | **共享只读块索引与来源目录**：4 KiB radix 索引结构、按需解析、CoW 路径复制与有界回收（BlockGC）。 |
| [FILE-ACCESS.md](idaxfs/FILE-ACCESS.md) | **文件访问与私有写入隔离**：普通页与共享范围共存、`read` 短期窗口、`mmap` 紧凑窗口、写时私有化与 Direct I/O 屏障。 |
| [NATIVE-CHECKPOINT.md](idaxfs/NATIVE-CHECKPOINT.md) | **原生 Checkpoint 与快速恢复**：原位封层、原子发布、驻留页交接、空闲页回收与有界 EPT 预映射。 |
| [OPTIMIZATIONS.md](idaxfs/OPTIMIZATIONS.md) | **核心优化点详解**：逐项拆解每项优化的瓶颈来源、设计手法与量化收益。 |
| [MEMORY-IO-ANALYSIS.md](idaxfs/MEMORY-IO-ANALYSIS.md) | **内存口径与 I/O 分析**：宿主 PFN 并集统计、`struct page` 元数据账本、预读策略与 strace 行为分析。 |
| [PERFORMANCE.md](idaxfs/PERFORMANCE.md) | **性能评估报告**：当前实现结果、18 场景完整矩阵、Checkpoint 拆解与机制微基准。 |
| [TRADEOFFS.md](idaxfs/TRADEOFFS.md) | **设计取舍与系统局限**：逐项剖析每个技术决策的利弊权衡、适用边界与后续演进方向。 |
| [BUILD.md](idaxfs/BUILD.md) | **构建指南**：内核、QEMU、Rust 服务与基线依赖的完整编译步骤。 |
| [TESTING.md](idaxfs/TESTING.md) | **测试体系**：单元测试、提交中断恢复测试、KASAN/KCSAN 与 VM 集成实验入口。 |
| [REPOSITORY.md](idaxfs/REPOSITORY.md) | **仓库发布规范**：单文件 1 MiB 上限、数据白名单与 Git 历史清理规则。 |

### 2. 研究动机、基线对比与评估规划（`docs/moti/`）

| 目录 / 文档 | 内容定位 |
| :--- | :--- |
| [moti/README.md](moti/README.md) | 研究动机、基线系统、部署记录、工作负载与评估规划总入口。 |
| [moti/README.md](../moti/README.md) | 动机实验的固定输入、基线与运行入口。 |
| [实验代码](../moti/experiments/README.md) | 单应用、多轮执行和 RL 分叉实验。 |
| [工作负载与策略](../idaxfs/performance/WORKLOADS.md) | 三项真实代码任务、七条轨迹与调度过程。 |
| [结果目录](../moti/results/README.md) | 动机实验的汇总与原始结果位置。 |

### 3. Agent 沙箱集成（`docs/sandbox/`）

| 文档 | 内容定位 |
| :--- | :--- |
| [AgentENV / Firecracker M1 移植计划](sandbox/idax_firecracker_agentenv_m1_plan.md) | 保持沙箱生命周期接口，移植 IDAX 共享映射设备、增量 checkpoint/restore、持久化与回收。 |
| [M1 实现与反馈](../IDAX_sandbox/README.md) | 源码、构建入口、P0–P4 验收与两轮真实任务对照。 |
| [M1.5 fork 时延优化计划](../IDAX_sandbox/improvements/M1.5_fork/idax_firecracker_m1_5_fork_latency_plan.md) | 下一阶段先拆解捕获后的恢复就绪时延，再定向优化并复核 M1 收益。 |

## 当前实现与优化记录

当前来源准备与窗口策略对应 [Round 2](../idaxfs/improvement/IDAX-next/idax_round2_optimization_report.md) 和 [Round 3](../idaxfs/improvement/round3/idax_round3_optimization_report.md)。交接期间并行预读来源并暂缓父 VM 的 EPT 预填，正常运行继续同步预填新紧凑窗口，子分支恢复完成热范围准备。默认开关见 [lightweight-features.json](../idaxfs/linux/qemu/lightweight-features.json)。
