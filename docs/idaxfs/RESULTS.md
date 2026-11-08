# 当前验证与性能结果

当前实现基于 P20。性能数据、配置和解释统一维护在 [performance](../performance/README.md)。

| 内容 | 入口 |
| --- | --- |
| 总体对比及覆盖范围 | [实验结果](../performance/RESULTS.md) |
| 测试对象、配置与意义 | [实验配置](../performance/CONFIGURATIONS.md) |
| 详细读写 | [读写结果](../performance/details/READ_WRITE.md) |
| 内存成本 | [内存结果](../performance/details/MEMORY.md) |
| 暂停、恢复和持久确认 | [checkpoint 结果](../performance/details/CHECKPOINT.md) |
| 复现与补测 | [运行方法](../performance/TESTING.md) · [后续实验](../performance/NEXT_EXPERIMENTS.md) |

P20 正确性检查覆盖 basic、KASAN、KCSAN 的准备、转换、并发别名、故障注入、两代封存、持久化及重启；basic 文件系统压力、普通 DAX、透明大页回退及 60 项 Python 单元测试通过。最终诊断用例的内存访问与并发报告为空，证据见[验证记录](../performance/evidence/validation/summary.json)。

新增测试使用逐字节内容比较与独立 e2fsck，执行方式见[测试方案](TESTING.md)。本次目录整理复查源码入口、文档链接和既有结果汇总；新增性能采集按后续实验方案执行。
