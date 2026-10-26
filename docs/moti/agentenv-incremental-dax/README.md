# Incremental DAX：实现、验证与设计资料

工作区：[incremental-dax](../../incremental-dax/README.md)。最近一次审查：**2026-10-24**。

目前已有可独立挂载的实验性文件系统：复用 ext4，支持按页 COW、混合 mmap、原位封层、父实例继续运行和子实例共享。初始层与 checkpoint 新层走同一条只读 DAX 路径。本次检查修复了存储身份、错误处理与恢复方面的问题，并扩展了真实挂载测试。

**核心机制已经验证：共同来源的文件页跨 VM 共享，写入按页私有化，checkpoint 原位封层。** 当前主要性能成本是宿主索引与事务处理，以及恢复后的映射重建。扩展 KCSAN 压力测试中，A11 留有一项待定位的内核竞争报告。

## 先读这两篇

| 文档 | 回答的问题 |
| --- | --- |
| [当前实现：如何工作、已经能做什么](current/implementation.md) | 数据怎样共享，写入与 checkpoint 怎样交接，moti 的设想实现到了哪里 |
| [本次审查：修复、测试与结论](current/validation.md) | 修复的问题、通过的测试与待定位的失败报告 |

这两篇描述当前实现与验证结果。下面的设计资料保留原有编号，方便对照 A1～A13。

## 分类索引

| 分类 | 文档 |
| --- | --- |
| 设计与计划 `design/` | [02 文件系统设计与模块](design/02-change-points.md)、[03 A/B 阶段实施计划](design/03-implementation-plan.md)、[05 guest DAX 实现计划](design/05-dax-implementation-plan.md)、[06 DAX 概念入门](design/06-dax-concepts.md) |
| 环境与源码参考 `reference/` | [01 AgentENV 调用链](reference/01-code-structure.md)、[04 开发环境](reference/04-prepared-environment.md) |
| 历史记录 `archive/` | [初始导航与实验依据](archive/initial-index.md)、[旧环境/设计拆分导航](archive/04-environment-and-dax-design.md) |
| 当前性能与共享性 | [OverlayBD 对照结论](../../incremental-dax/performance/02-overlaybd-comparison/docs/SUMMARY.md)、[实测开销分解](../../incremental-dax/performance/02-overlaybd-comparison/docs/RESULTS.md)、[测量方法](../../incremental-dax/performance/02-overlaybd-comparison/docs/DETAILS.md)、[复现](../../incremental-dax/performance/02-overlaybd-comparison/docs/TESTING.md) |
| 此前性能优化 | [增量映射与批量绑定](../../incremental-dax/performance/01-incremental-checkpoint/docs/SUMMARY.md)、[优化后验证](../../incremental-dax/performance/01-incremental-checkpoint/docs/VALIDATION.md) |
| 下一步实现计划 | [A14 OverlayBD 原文件封层与增量 DAX 映射](../../incremental-dax/steps/A14/README.md)：异步准备、批量交接、统一整页层及完整验收 |
| 原始验收证据 | [A1～A13 分步记录](../../incremental-dax/steps)、[本次审查结果](../../incremental-dax/results/audit/README.md) |

原始目标见 [moti](../moti/moti.md)。构建、guest 操作和单项测试入口见 [Linux 环境说明](../../incremental-dax/linux/README.md)。
