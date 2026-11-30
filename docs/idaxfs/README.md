# Incremental DAX 项目文档

更新：2026-11-30。最新 checkpoint 优化已完成 P0–P5；结果与未达验收项见[阶段结果](../improvement/20261129-checkpoint-latency/RESULTS.md)。本目录保留总体设计与构建入口。

IDAX 面向反复保存状态、从同一状态派生多个虚拟机的 Agent 工作负载。它让基础镜像和 checkpoint 中的不可变文件页在宿主机只保留一份，供多个 VM 直接访问；各 VM 的修改使用自己的普通文件缓存和写层。修改封存后，也能加入共享。

当前 native 实现复用 ext4 的文件语义、Linux 的私有页与写回，以及 OverlayBD 的持久层格式。IDAX 负责文件范围到封存来源的关联、共享映射、checkpoint 和 VM 恢复协调。

## 阅读顺序

| 文档 | 回答的问题 |
| --- | --- |
| [总体架构](ARCHITECTURE.md) | 各组件负责什么，一次文件访问经过哪里？ |
| [文件访问与写入](FILE-ACCESS.md) | read、mmap、首次写入和 fsync 如何保持一致？ |
| [来源清单与启动](SOURCE-CATALOG.md) | 如何找到文件页，如何提前准备，清单怎样更新？ |
| [Checkpoint 与 VM 恢复](NATIVE-CHECKPOINT.md) | 如何封层、继续运行、派生子 VM 和释放旧来源？ |
| [内存与 I/O](MEMORY-IO-ANALYSIS.md) | 共享节省了什么，额外内存和冷读成本来自哪里？ |
| [动机与设计差距](ideas.md) | 当前设计实现了 moti 的哪些目标，还缺哪些能力与证据？ |
| [设计演进](CHANGES.md) | 为什么从池路线走到现在的设计？ |
| [构建](BUILD.md) / [功能验证](TESTING.md) | 如何构建和检查实现？ |

## 实验入口

[性能总结](../performance/RESULTS.md)给出 IDAX 与 OverlayBD 的具体数据、样本数和版本；[实验设置](../performance/CONFIGURATIONS.md)定义比较条件；[复现方法](../performance/TESTING.md)提供命令；[下一步实验](../performance/PLAN.md)列出补测顺序。

启动优化基线的三轮单实例结果：IDAX 启动 2.988 s，OverlayBD 2.825 s；工具累计 15.546 / 16.312 s；稳态内存 999.980 / 969.984 MiB。内存优化版本的四实例稳态内存为 2910.789 / 4227.051 MiB，配对节省约 31.3%。随后 C1 的连续工具轮、最终 fanout 及读写回归使用新的测量矩阵，单独报告。

原始数据集中在 [performance/data](../performance/data/README.md)。历史 N0/N1、S0/S1 的对应关系见性能总结。本文档中的“当前实现”包含预生成清单与二进制发布；运行它需要显式选择 `s1` 及对应参数。
