# 当前实现文档

文档对应截至 P20 的实现，按功能组织。实验配置、数据和结论集中在 [performance](../performance/README.md)。

| 层级 | 文档 |
| --- | --- |
| 总体 | [架构与数据流](ARCHITECTURE.md) · [实现要点与源码](CHANGES.md) |
| 使用与验证 | [构建环境](details/build.md) · [测试方案](TESTING.md) · [结果入口](RESULTS.md) |
| 读写 | [读写、并发及写回](details/data-path.md) · [待用页](details/prepared-pages.md) |
| 索引与映射 | [存储与发布索引](details/storage.md) · [DAX 索引与页表](details/dax-transition.md) |
| 生命周期 | [写入与回收](details/write-lifecycle.md) · [checkpoint 与恢复](details/checkpoint.md) |
| 评测技术 | [内存计量](details/memory.md) · [转换诊断](details/measurement.md) · [OverlayBD 对照](details/agentenv.md) |
