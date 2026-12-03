# IncrementalDAX 文档总览

本目录收录 **IncrementalDAX（IDAX）** 项目的完整技术文档、研究动机、评估设计与复现说明。IDAX 是一套面向**有状态 Agent 沙箱**的文件系统与存储协同方案，核心目标是在每个 rollout 保持独立虚拟机（VM）强隔离的前提下，让同源派生的多个沙箱在宿主机上共享不可变文件内容的物理内存页（包括基础镜像与增量 checkpoint 新封存的数据），同时将所有写入隔离在各自的私有层中。

## 推荐阅读路径

如果你是**第一次了解项目**，建议按以下顺序阅读：

1. [项目总入口](../README.md)：快速了解仓库布局、软件栈版本与定位。
2. [IDAX 系统总览](idaxfs/README.md)：从系统设计的角度，用平实的语言理解 IDAX 要解决的核心矛盾、整体思路、关键机制与实测效果。
3. [系统架构](idaxfs/ARCHITECTURE.md)：理清 guest 内核、QEMU、KVM、用户态存储服务与控制器的职责边界，以及三级地址映射关系。
4. [性能优化详解](idaxfs/OPTIMIZATIONS.md) 与 [设计取舍（Tradeoffs）](idaxfs/TRADEOFFS.md)：了解每一项工程优化的来龙去脉，以及设计上为了这些收益付出了哪些代价。
5. [性能测试报告](idaxfs/PERFORMANCE.md)：查看 18 个真实 Agent 场景的端到端对比数据与 4 项机制微基准实验。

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
| [PERFORMANCE.md](idaxfs/PERFORMANCE.md) | **性能评估报告**：18 场景端到端结果、Checkpoint 阶段拆解与 4 项机制微基准。 |
| [TRADEOFFS.md](idaxfs/TRADEOFFS.md) | **设计取舍与系统局限**：逐项剖析每个技术决策的利弊权衡、适用边界与后续演进方向。 |
| [BUILD.md](idaxfs/BUILD.md) | **构建指南**：内核、QEMU、Rust 服务与基线依赖的完整编译步骤。 |
| [TESTING.md](idaxfs/TESTING.md) | **测试体系**：单元测试、提交中断恢复测试、KASAN/KCSAN 与 VM 集成实验入口。 |
| [REPOSITORY.md](idaxfs/REPOSITORY.md) | **仓库发布规范**：单文件 1 MiB 上限、数据白名单与 Git 历史清理规则。 |

### 2. 研究动机、基线对比与评估规划（`docs/moti/`）

| 目录 / 文档 | 内容定位 |
| :--- | :--- |
| [moti/README.md](moti/README.md) | 研究动机、基线系统、部署记录、工作负载与评估规划总入口。 |
| [moti/moti.md](moti/moti.md) 与 [COW和DAX对比.md](moti/COW和DAX对比.md) | 有状态 Agent 沙箱的存储与内存痛点分析，以及 CoW 内存映像与 DAX 方案的机理对比。 |
| [moti/baselines/](moti/baselines/README.md) | `AgentENV` 与 `TrEnv-X` 两个基线系统的架构与适配范围说明。 |
| [moti/workload/](moti/workload/README.md) | Prettier、Sphinx、Xarray 等固定工作负载的构造与特征说明。 |
| [moti/evaluation/](moti/evaluation/README.md) | 面向系统论文评估的指标口径、实验矩阵与方法论设计。 |
| [moti/deployment/](moti/deployment/README.md) | 基线部署与在线 Agent 实验复现步骤。 |
