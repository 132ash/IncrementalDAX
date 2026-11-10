# 数据附录

结论见[核心性能差异](../history/20261109/RESULTS.md)，原因见[瓶颈分析](../history/20261109/BOTTLENECKS.md)。本目录保存完整测量表，数值为各轮中位数，方括号为最小–最大值，N 为样本数。指标定义见[实验配置](../history/20261109/CONFIGURATIONS.md)。

| 完整矩阵 | 逐轮数据 |
| --- | --- |
| [读写](READ_WRITE.md)：首次／重复写、映射对照、热读、并发写、混合、冷读和 fsync | [首次写 CSV](write-samples.csv)、[普通 IO CSV](io-samples.csv) |
| [内存](MEMORY.md)：1／4 VM、准备／消费／取消、池驻留与发布进程堆 | [多 VM CSV](memory-samples.csv)、[准备页 CSV](preparation-samples.csv) |
| [checkpoint](CHECKPOINT.md)：两代 durable／memory、暂停分项与恢复 | [checkpoint CSV](checkpoint-samples.csv) |

数据表与 CSV 由 `python3 benchmarks/reporting/summarize.py` 从 [current.json](../evidence/current.json) 生成。

![首次写、内存与 checkpoint 对比](comparison.png)

图中误差线为最小–最大值。[SVG](comparison.svg)／[PDF](comparison.pdf)。
