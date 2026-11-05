# 性能优化与完整评测

当前代码与 OverlayBD 的统一对照见[第 15 轮完整评测](15-full-evaluation/README.md)，关键结果汇总在[项目结果页](../docs/RESULTS.md)。

| 目录 | 内容 | 入口 |
| --- | --- | --- |
| `12-checkpoint-fsync` | 后台写回、范围 fsync、持久化与索引引用优化 | [结果](12-checkpoint-fsync/RESULTS.md) |
| `13-checkpoint-batching` | 批量交接、控制协议与读写请求路径优化 | [实现与实验](13-checkpoint-batching/README.md) |
| `14-async-checkpoint` | 候选索引预写、暂停内根切换、解冻后回收 | [实现与实验](14-async-checkpoint/README.md) |
| `15-full-evaluation` | 三步优化整合后的读写、内存、checkpoint 与正确性评测 | [方案与复现](15-full-evaluation/README.md) · [全部表格](15-full-evaluation/TABLES.md) |

每轮的 `evidence/` 保存该轮源码指纹、原始记录和压缩证据。当前实现说明见[总体架构](../docs/ARCHITECTURE.md)和[主要改动](../docs/CHANGES.md)，运行盘与构建缓存保存在忽略提交的本地目录。
