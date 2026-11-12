# 项目文档

目标是低开销的增量 DAX：多个 VM 共享不可变文件的宿主页缓存，checkpoint 后把新增私有内容纳入共享，同时保持读写、文件同步和 checkpoint 性能。

| 阅读顺序 | 文档 | 内容 |
| --- | --- | --- |
| 1 | [当前架构](ARCHITECTURE.md) | 现有池实现的数据路径、所有权、同步与 checkpoint |
| 2 | [内存与 IO 分解](MEMORY-IO-ANALYSIS.md) | 当前成本、关键实验、历史路线的收益与瓶颈 |
| 3 | [演进记录](CHANGES.md) | A11 至当前优化的设计变化与源码入口 |
| 4 | [构建环境](BUILD.md) | 内核、QEMU、存储服务及 OverlayBD 对照 |
| 5 | [语义验证](TESTING.md) | 共享、私有化、文件同步和 checkpoint 的关键检查 |

实验配置、运行方法和最新结果统一位于 [performance](../performance/README.md)。多个优化阶段的设计和数据集中于 [improvement/history](../improvement/history/README.md)。

下一版的 [OverlayBD 原生路线](../improvement/20261112-overlaybd-native/README.md) 将私有页、写回和持久索引交回原生实现，在封层后完成共享转换；[实施计划](../improvement/20261112-overlaybd-native/PLAN.md)按阶段验收推进。当前架构与下一版计划分别维护。
