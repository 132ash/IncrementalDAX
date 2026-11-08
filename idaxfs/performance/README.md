# 性能优化与完整评测

当前实现见[第 20 轮写入转换](20-write-transition/README.md)，准备基础见[第 19 轮](19-write-path/README.md)，发布与同步链路见[第 18 轮](18-checkpoint-pipeline/README.md)，内存版本切分与映射保留见[第 17 轮](17-inplace-dax-seal/README.md)。[第 16 轮](16-checkpoint-handoff/README.md)保存原 RAM 路径的交接优化，[第 15 轮](15-full-evaluation/README.md)保存三步优化整合后的完整对照。关键结果汇总在[项目结果页](../docs/RESULTS.md)。

第 17 轮已实现共享设备页、保留 P 映射的封存、memory 完成模式及后台持久化。第 18 轮实现常驻分块发布、ublk 与提前写出、版本化紧凑控制描述。

| 目录 | 内容 | 入口 |
| --- | --- | --- |
| `12-checkpoint-fsync` | 后台写回、范围 fsync、持久化与索引引用优化 | [结果](12-checkpoint-fsync/RESULTS.md) |
| `13-checkpoint-batching` | 批量交接、控制协议与读写请求路径优化 | [实现与实验](13-checkpoint-batching/README.md) |
| `14-async-checkpoint` | 候选索引预写、暂停内根切换、解冻后回收 | [实现与实验](14-async-checkpoint/README.md) |
| `15-full-evaluation` | 三步优化整合后的读写、内存、checkpoint 与正确性评测 | [方案与复现](15-full-evaluation/README.md) · [全部表格](15-full-evaluation/TABLES.md) |
| `16-checkpoint-handoff` | 运行期增量登记与确认、绑定核验缓存、共享读缺页批处理；checkpoint 对照及读写、内存回归 | [方案与复现](16-checkpoint-handoff/README.md) · [全部表格](16-checkpoint-handoff/TABLES.md) |
| `17-inplace-dax-seal` | 保留映射的封存、memory 切分、后台保存及阶段验证 | [方案总览](17-inplace-dax-seal/README.md) · [结果](17-inplace-dax-seal/docs/RESULTS.md) |
| `18-checkpoint-pipeline` | 常驻分块发布、ublk 与提前写出、紧凑 memory 协议 | [实现](18-checkpoint-pipeline/docs/IMPLEMENTATION.md) · [测试](18-checkpoint-pipeline/docs/TESTING.md) · [结果](18-checkpoint-pipeline/docs/RESULTS.md) |
| `19-write-path` | 首次私有化、连续映射批处理、目标池与元数据准备、共享后台执行者 | [实现](19-write-path/docs/IMPLEMENTATION.md) · [测试](19-write-path/docs/TESTING.md) · [结果](19-write-path/docs/RESULTS.md) |
| `20-write-transition` | 待用页引用、候选登记直达、DAX 原位转换、批量 TLB 刷新及完整生命周期 | [实现](20-write-transition/docs/IMPLEMENTATION.md) · [测试](20-write-transition/docs/TESTING.md) · [结果](20-write-transition/docs/RESULTS.md) |

已完成评测的 `evidence/` 保存该轮基线版本、原始记录和压缩证据。当前实现说明见[总体架构](../docs/ARCHITECTURE.md)和[主要改动](../docs/CHANGES.md)，运行盘与构建缓存保存在忽略提交的本地目录。
