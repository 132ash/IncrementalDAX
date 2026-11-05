# 性能优化与完整评测

当前 checkpoint 交接与恢复访问优化见[第 16 轮评测](16-checkpoint-handoff/README.md)，结果与证据分别见[表格](16-checkpoint-handoff/TABLES.md)和[证据索引](16-checkpoint-handoff/evidence/README.md)。第 15 轮保存三步优化整合后的完整对照，关键结果汇总在[项目结果页](../docs/RESULTS.md)。

下一轮[缓存页原地封存方案](17-inplace-dax-seal/README.md)已整理实现计划与完整测试方案：checkpoint 保留页 P 的映射，后台保存 OverlayBD 数据，后续写入转到新缓存 Q。

| 目录 | 内容 | 入口 |
| --- | --- | --- |
| `12-checkpoint-fsync` | 后台写回、范围 fsync、持久化与索引引用优化 | [结果](12-checkpoint-fsync/RESULTS.md) |
| `13-checkpoint-batching` | 批量交接、控制协议与读写请求路径优化 | [实现与实验](13-checkpoint-batching/README.md) |
| `14-async-checkpoint` | 候选索引预写、暂停内根切换、解冻后回收 | [实现与实验](14-async-checkpoint/README.md) |
| `15-full-evaluation` | 三步优化整合后的读写、内存、checkpoint 与正确性评测 | [方案与复现](15-full-evaluation/README.md) · [全部表格](15-full-evaluation/TABLES.md) |
| `16-checkpoint-handoff` | 运行期增量登记与确认、绑定核验缓存、共享读缺页批处理；checkpoint 对照及读写、内存回归 | [方案与复现](16-checkpoint-handoff/README.md) · [全部表格](16-checkpoint-handoff/TABLES.md) |
| `17-inplace-dax-seal` | 计划：同页从可写缓存转为只读 DAX 来源、后台持久化，以及完整性能与正确性对照 | [方案总览](17-inplace-dax-seal/README.md) · [实现计划](17-inplace-dax-seal/docs/PLAN.md) · [测试计划](17-inplace-dax-seal/docs/TESTING.md) |

已完成评测的 `evidence/` 保存该轮源码指纹、原始记录和压缩证据。当前实现说明见[总体架构](../docs/ARCHITECTURE.md)和[主要改动](../docs/CHANGES.md)，运行盘与构建缓存保存在忽略提交的本地目录。
