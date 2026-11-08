# 实验源码入口

实验源码与结果分开维护：本目录保存负载、采集和运行工具，[performance](../performance/README.md)保存当前数据及解释。

| 入口 | 用途 |
| --- | --- |
| `experiments/case.py` | 单次读写、预同步／立即 checkpoint、持续／突发负载 |
| `experiments/write_case.py` | 首次写、池准备、重复写及独立诊断 |
| `experiments/write_matrix.py` | 两系统串行交替、命令记录、失败保留及运行盘清理；支持 `--dry-run` |
| `experiments/write_report.py` | 从命令及原始样本汇总中位数、范围、资源和恢复后访问 |
| `experiments/diagnose.py` | 汇总机制、CPU 栈和分配来源 |
| `experiments/frequency.py` | 保存、设置和恢复比较用 CPU 调频 |
| `memory.py` | 1／4 VM 的实际物理页并集、PSS、封存和下一代覆盖 |
| `summarize.py` | 从当前证据生成详细结果表 |
| `experiments/checkpoint_ranges.rs` | 固定范围多次覆写与持久索引复用示例 |
| `experiments/publication_probe.rs` | 元数据缓冲 writer 的实际调用及同步成本 |

`transaction.py`、`run.py`、`guest_transaction.py` 等提供共同的 VM、负载和控制协议。C 文件实现低开销读写、页触读及采样；`metrics.py`、`host_pages.py` 和 `resident_files.py` 采集进程及物理页数据。

所有命令在项目根目录执行，具体配置与复现见[运行方法](../performance/TESTING.md)。输入按原始字节和版本内容比较，快照独立执行 e2fsck。
