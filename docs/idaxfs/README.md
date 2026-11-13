# 项目文档

目标是低开销的增量 DAX：多个 VM 共享不可变文件的宿主页缓存，checkpoint 后把新增私有内容纳入共享，同时保持读写、文件同步和 checkpoint 性能。

| 阅读顺序 | 文档 | 内容 |
| --- | --- | --- |
| 1 | [实现架构](ARCHITECTURE.md) | native P1–P4 入口，以及历史池实现的数据路径、所有权、同步与 checkpoint |
| 2 | [内存与 IO 分解](MEMORY-IO-ANALYSIS.md) | 当前成本、关键实验、历史路线的收益与瓶颈 |
| 3 | [演进记录](CHANGES.md) | A11 至当前优化的设计变化与源码入口 |
| 4 | [构建环境](BUILD.md) | 内核、QEMU、存储服务及 OverlayBD 对照 |
| 5 | [语义验证](TESTING.md) | 共享、私有化、文件同步和 checkpoint 的关键检查 |

实验配置、运行方法和最新结果统一位于 [performance](../performance/README.md)。多个优化阶段的设计和数据集中于 [improvement/history](../improvement/history/README.md)。

[OverlayBD 原生路线](../improvement/20261112-overlaybd-native/README.md) 已接通 P1–P4：普通 page cache 管理私有页，native index 管理持久映射，原位封层后交接驻留来源，完整 VM 恢复重建外部只读绑定。发布、恢复和引用语义见 [NATIVE-CHECKPOINT.md](NATIVE-CHECKPOINT.md)，当前与历史未达标项见[阶段报告](../improvement/20261112-overlaybd-native/RESULTS.md)。
