# 历史导航（实施前）

保留初始设计背景与实验依据。当前状态请从 [主索引](../README.md) 阅读。

# 基于 AgentENV 实现增量 DAX：源码分析与修改计划

本文对应当前仓库的 [motivation](../../../motivation/README.md) 和 [moti 设计](../../moti/moti.md)。代码结构部分描述本地 AgentENV 源码；设计与计划部分描述需要新增的系统。

最终目标是：**所有不可变的只读层使用同一套数据身份和 DAX 共享机制。初始镜像中的层、checkpoint 封存产生的层，在读取、映射、共享和回收时没有区别。** 每个实例只有当前可写层是私有的。

同一份只读数据用 `(只读层编号, 层内字节偏移)` 标识。父实例与多个子实例读取它时，都映射到同一个宿主共享存储对象的相同位置；创建新快照不改变已有数据的身份。改写产生新数据，封存后获得新身份，随后也通过完全相同的路径共享。

开发分为两个阶段：**先完成可以单独挂载、读写、checkpoint 和分叉的文件系统，再接入 AgentENV 的设备、VM 快照和沙箱生命周期。** 文件系统核心不依赖 AgentENV 的 API、sandbox ID 或 VM 内存快照。

## 文档导航

| 问题 | 文档 |
| --- | --- |
| 1. AgentENV 的代码结构怎样？ | [代码结构与关键调用链](../reference/01-code-structure.md) |
| 2. 数据如何统一共享，模块怎样划分，接下来读什么？ | [文件系统设计、概念解释与修改位置](../design/02-change-points.md) |
| 3. 如何先独立完成文件系统，再集成沙箱？ | [分模块实现与测试计划](../design/03-implementation-plan.md) |
| 4. 已经准备了什么环境，如何构建和启动？ | [已准备的环境](../reference/04-prepared-environment.md) |
| 5. guest 中的 DAX 文件系统应该怎样实现？ | [DAX 实现计划](../design/05-dax-implementation-plan.md) |
| 6. DAX、pmem、独立层文件和设备地址绑定是什么？ | [DAX 与增量封层路线入门](../design/06-dax-concepts.md) |

如果不熟悉文件系统与虚拟内存，建议先读第 6 篇，再读第 5 篇的实现路线。

当前设备路线保留 OverlayBD 式独立层文件，预留 guest DAX 地址范围，并在 checkpoint 原位封层后增量绑定新文件；设备/VMM 适配在独立实验阶段开发和验证。

## 分析边界

文中将“现有源码行为”“建议新增设计”“需要实验确认的能力”分开表述。新接口名、模块名和测试名都是建议，不代表已经存在或已经运行通过。测试围绕字节正确性、共享身份、写隔离和恢复语义展开，不安排固定软件版本、提交或文件哈希核验步骤。

需要特别区分三件事：

- AgentENV 已经有 `close_seal + restack`，能将旧 upper 原地封层并继续写新 upper；lower 也已经有合并索引及缓存。
- Firecracker 的本地 API schema 已经声明 `/pmem/{id}`，但 AgentENV 当前没有调用它。仓库中是 Firecracker 客户端和下载配置，没有 VMM 实现或 guest 内核源码，不能据此保证实际二进制的 DAX、pmem C/R 或动态映射能力。这些问题放在文件系统完成后的沙箱适配阶段解决。
- `motivation` 中的 TrEnv-X checkpoint DAX 扩展展示了文件内容共享的条件收益，但重建 staging VM、不保留任意进程状态，而且转换成本没有计入工具计时。它可作收益参照，不能代替新系统的完整 C/R 验收。

## 如何使用已有实验

以 [当前结果索引](../../../motivation/results/README.md) 和 [Exp3 协议](../../../motivation/experiments/exp3-RL-fork/README.md) 为准。`docs/moti/moti.md` 保留了历史 Exp3/4/5 的叙述和部分已不存在的路径；本仓库现在的 Exp3 对应历史 Exp5。

当前三任务 BPO 报告中，TrEnv-X 相比 AgentENV balloon-off 的文件内容物理峰值分别降低 [29.0%（Prettier）](../../../motivation/results/exp3-RL-fork/prettier-6604/summary.md)、[60.7%（Xarray）](../../../motivation/results/exp3-RL-fork/xarray-6992/summary.md)、[43.2%（Sphinx）](../../../motivation/results/exp3-RL-fork/sphinx-7590/summary.md)。这些是不同系统、每组一次运行、按 segment 采样得到的优化空间，不能直接当作新实现的收益。当前 checkout 也不包含复算所需 raw 数据。

实现主线只有“所有只读层统一 DAX”这一套机制。主要实验比较 AgentENV 原 block 路径与集成后的统一 DAX 路径；如需分析收益来自哪些历史数据，可按层的创建时点分类统计，无需实现两套存储机制。先验证文件状态、进程状态和分支隔离，再统计 checkpoint、共享页准备、恢复和执行的完整成本。
