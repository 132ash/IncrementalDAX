# 项目文档

目标是低开销的增量 DAX：多个 VM 共享不可变文件的宿主页缓存，checkpoint 后把新增私有内容纳入共享，同时保持读写、文件同步和 checkpoint 性能。

| 阅读顺序 | 文档 | 内容 |
| --- | --- | --- |
| 1 | [实现架构](ARCHITECTURE.md) | native P1/P2 入口，以及历史池实现的数据路径、所有权、同步与 checkpoint |
| 2 | [内存与 IO 分解](MEMORY-IO-ANALYSIS.md) | 当前成本、关键实验、历史路线的收益与瓶颈 |
| 3 | [演进记录](CHANGES.md) | A11 至当前优化的设计变化与源码入口 |
| 4 | [构建环境](BUILD.md) | 内核、QEMU、存储服务及 OverlayBD 对照 |
| 5 | [语义验证](TESTING.md) | 共享、私有化、文件同步和 checkpoint 的关键检查 |

实验配置、运行方法和最新结果统一位于 [performance](../performance/README.md)。多个优化阶段的设计和数据集中于 [improvement/history](../improvement/history/README.md)。

[OverlayBD 原生路线](../improvement/20261112-overlaybd-native/README.md) 已完成 P1 和 P2：普通 page cache 管理私有页，native index 管理持久映射，不可变来源条目提供共享读取。G2 在 `schedutil` 主配置下完成，E2、规定的 E1 私有热读/同步回归及 KASAN/lockdep 检查通过；完整 E1 扩展回归和 governor 敏感性中的未达标项见[阶段报告](../improvement/20261112-overlaybd-native/RESULTS.md)。按用户要求，本轮在 G2 后停止；原位 checkpoint 和完整 VM 部署保留为尚未开始的 [P3/P4 计划](../improvement/20261112-overlaybd-native/PLAN.md)。
