# Incremental DAX：实现、验证与设计资料

工作区：[incremental-dax](../../incremental-dax/README.md)。最近一次审查：**2026-10-24**。

目前已有可独立挂载的实验性文件系统：复用 ext4，支持按页 COW、混合 mmap、原位封层、父实例继续运行和子实例共享。初始层与 checkpoint 新层走同一条只读 DAX 路径。本次检查修复了存储身份、错误处理与恢复方面的问题，并扩展了真实挂载测试。

**核心机制已经验证；还不能认定为“无 bug 的完整系统”或已经证明端到端低开销。** 扩展 KCSAN 压力测试保留了未解决的内核诊断，性能结论也需限定在实际测量范围内。

## 先读这两篇

| 文档 | 回答的问题 |
| --- | --- |
| [当前实现：如何工作、已经能做什么](current/implementation.md) | 数据怎样共享，写入与 checkpoint 怎样交接，moti 的设想实现到了哪里 |
| [本次审查：修复、测试与结论](current/validation.md) | 发现并修复了什么，哪些测试通过，哪些结论还不能下 |

这两篇描述现状。下面的旧设计资料保留原有编号，方便对照 A1～A13，但不以其中的未来时态判断当前进度。

## 分类索引

| 分类 | 文档 |
| --- | --- |
| 设计与计划 `design/` | [02 文件系统设计与模块](design/02-change-points.md)、[03 A/B 阶段实施计划](design/03-implementation-plan.md)、[05 guest DAX 实现计划](design/05-dax-implementation-plan.md)、[06 DAX 概念入门](design/06-dax-concepts.md) |
| 环境与源码参考 `reference/` | [01 AgentENV 调用链](reference/01-code-structure.md)、[04 开发环境](reference/04-prepared-environment.md) |
| 历史记录 `archive/` | [初始导航与实验依据](archive/initial-index.md)、[旧环境/设计拆分导航](archive/04-environment-and-dax-design.md) |
| 当前性能与共享性 | [OverlayBD 对照结论](../../incremental-dax/performance/comparison/README.md)、[实测开销分解](../../incremental-dax/performance/comparison/RESULTS.md)、[方法与复现](../../incremental-dax/performance/comparison/METHODOLOGY.md) |
| 此前性能优化 | [增量映射与批量绑定](../../incremental-dax/performance/optimization/README.md)、[优化后验证](../../incremental-dax/performance/optimization/VALIDATION.md) |
| 原始验收证据 | [A1～A13 分步记录](../../incremental-dax/steps)、[本次审查结果](../../incremental-dax/results/audit/README.md) |

原始目标见 [moti](../moti/moti.md)。构建、guest 操作和单项测试入口见 [Linux 环境说明](../../incremental-dax/linux/README.md)。
