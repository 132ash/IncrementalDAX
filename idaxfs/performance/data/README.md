# 实验数据

每个目录对应独立实现与配置。结果总结见[RESULTS.md](../RESULTS.md)，优化阶段数据见[improvement/history](../../improvement/history/README.md)。

| 目录 | 核心问题 | 保留记录 |
| --- | --- | --- |
| [20261109-microbench](20261109-microbench/) | 首次COW、热读、fsync、小块写出、checkpoint恢复和多VM共享 | measurements.json；IO/写入/checkpoint/内存/准备页逐轮CSV |
| [agent-files-20261110](agent-files-20261110/) | 三个源码工作区、1/4 VM、两次checkpoint | plan、summary、analysis、samples.csv和分项 |
| [base-cache-evicted-20261110](base-cache-evicted-20261110/) | 镜像准备缓存对总内存结论的影响 | plan、summary、analysis、samples.csv和分项 |
| [capacity-256m-20261110](capacity-256m-20261110/) | 256 MiB容量下的描述规模与初始化峰值 | plan、summary、analysis、samples.csv、描述大小 |
| [guest-peak-1g-20261110](guest-peak-1g-20261110/) | 1 GiB初始化峰值对照 | plan、summary、analysis、samples.csv、描述大小 |

`summary.json` 保留逐轮命令、checkpoint和内存测量，`analysis.json` 保存汇总与配对差，`samples.csv` 保存逐轮指标；`breakdown.json` 保存进程和缓存分项。2026-11-09的 `measurements.json` 保存正式样本和相关定位实验。历史原始路径是实验当时的配置值。

工作区批次可用 `python3 performance/scripts/report.py performance/data/<批次>` 重算汇总。数据范围与指标定义见[CONFIGURATIONS.md](../CONFIGURATIONS.md)。
