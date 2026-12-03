# IDAX / OverlayBD 性能数据

三个任务、GRPO / BPO / 并发 TVCache、4 / 7 条 rollout，共 18 个场景。
已完成 72 个正常样本和 36 个详细 I/O 样本；15 个历史样本用于环境校准。

## Git 中保留的汇总

| 文件 | 内容 |
| --- | --- |
| [comparison.png](comparison.png) / [SVG](comparison.svg) | 18 个场景的主要指标比值图 |
| [summary.csv](summary.csv) | 正常样本逐指标的次数、中位数、最小值和最大值 |
| [coverage.csv](coverage.csv) | 18 个场景的正常次数、详细 I/O 次数及逐指标状态 |
| [contract.json](contract.json) | 输入、资源、指标边界和单位 |
| [机制结果](mechanisms/README.md) | 范围查询、映射窗口、增量共享和多代验证的摘要 |

完整数值与解释见[结果报告](../RESULTS.md)。Git 的数据清单采用白名单；
原始记录和详细表格保留在本地，不进入发布历史。

## 本地生成的明细

| 文件 | 内容 |
| --- | --- |
| `samples.csv` | 逐次墙钟、CPU、checkpoint、restore、环境和原始路径 |
| `tools.csv`、`file-io.csv` | 原命令、逐工具耗时、CPU、缺页和 syscall I/O |
| `checkpoints.csv`、`restores.csv` | 逐切点保存分项与逐 child 恢复分项 |
| `memory.csv`、`page-cache.csv`、`cache-boundaries.csv` | 逐次物理内存、缓存分类和观察时点 |
| `io-summary.csv`、`backend-io.csv` | 详细回放与设备 I/O |
| `audit.json`、`mechanisms/*.json` | 命令、终态、验证和机制诊断记录 |

`sample_id` 关联各表；`raw_path` 指向本地原始来源。正式耗时、CPU 和内存
取正常样本，syscall I/O 取独立详细回放。GRPO 的 checkpoint/restore 为空。

在 `incremental-dax/` 下，完成[实验运行](../TESTING.md)后复算：

```bash
/usr/bin/python3 performance/scripts/core_agent_report.py
/usr/bin/python3 performance/scripts/core_agent_plot.py
/usr/bin/python3 performance/scripts/core_agent_document.py
```

上述报告脚本读取本地 `results/`，重新生成汇总和详细表格；仅从保留的
`summary.csv` 重绘图表可以单独运行 `core_agent_plot.py`。
