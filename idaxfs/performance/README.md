# 当前实验：P20 与 OverlayBD

本目录集中保存当前实现的配置、实验结果和证据。实现版本为 `754ece0`（P20），正式计时采于 2026-11-08。源码及功能说明见[项目文档](../docs/README.md)。

| 入口 | 内容 |
| --- | --- |
| [结果总览](RESULTS.md) | 当前结论、样本范围和覆盖状态 |
| [配置与测试对象](CONFIGURATIONS.md) | 系统路径、CPU／内存、准备状态及对照意义 |
| [读写结果](details/READ_WRITE.md) | 首次写、重复写、恢复后访问及完整矩阵缺项 |
| [内存结果](details/MEMORY.md) | 准备页、元数据、进程 RSS 及共享内存缺项 |
| [checkpoint 结果](details/CHECKPOINT.md) | 暂停、请求至确认、全流程成本及资源分项 |
| [复现方法](TESTING.md) | 稳定实验入口及结果重建 |
| [后续实验](NEXT_EXPERIMENTS.md) | 补齐读写、去重内存和 checkpoint 的优先顺序 |
| [证据](evidence/README.md) | 当前五个样本、诊断、验证和原始归档 |

当前对照包含 P20 准备后首次写三轮、P20 重复写一轮、OverlayBD 预读后首次写一轮。详细表由 `python3 benchmarks/summarize.py` 生成。历史阶段文件由 Git 历史保存，当前目录按实验主题维护。
