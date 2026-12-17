# IncrementalDAX 技术文档

| 问题 | 入口 |
| --- | --- |
| 系统怎样共享基础镜像和封存内容 | [设计总览](design/README.md) · [核心机制](design/03-core-mechanisms.md) · [取舍](design/04-tradeoffs-and-limitations.md) |
| 代码和构建分别在哪里 | [实现指南](implementation/README.md) · [代码地图](implementation/01-codebase-guide.md) · [接口与协议](implementation/02-interfaces-and-protocols.md) |
| 与原生 AgentENV 有什么差异 | [架构与生命周期](vs-agentenv/README.md) |
| 现在测什么、如何运行 | [评测口径](evaluation/README.md) · [任务与采样](../evaluation/workloads/README.md) · [统一入口](../evaluation/README.md) |
| 哪些优化已经生效 | [状态清单](../improvements/STATUS.md) · [最新应用验收](../improvements/handoff/results/ACCEPTANCE.md) |
| 下一阶段怎样验证 | [阶段索引](../improvements/README.md) · [计划引用位置](../improvements/REFERENCES.md) |

设计章节中的嵌套宿主和独立文件系统实验提供机制说明。当前端到端结果以 Django 与 Ruff 的配对回执为准。
